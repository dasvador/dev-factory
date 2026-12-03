"""AWS Lightsail Instance Management Service.

Automates Lightsail instance lifecycle for prod deployments:
- Create instance (per project, 1 instance = 1 app)
- Setup Docker + Traefik + SSH keys
- Register in Coolify
- Delete instance when no longer needed

Reference: my-developer/scripts/add-server.sh
"""

import asyncio
import logging
import os
import time
from typing import Any, Dict, Optional

import boto3

logger = logging.getLogger(__name__)

REGION = "ap-northeast-1"
AZ = f"{REGION}a"
BLUEPRINT = "amazon_linux_2023"  # amazon_linux_2 deprecated (CreateInstances NotFoundException)
BUNDLE = "small_3_0"  # 2GB RAM, 1 vCPU — adjust per need
KEY_PAIR = "LightsailDefaultKeyPair"
INSTANCE_NAME_PREFIX = "jang2su-app-"
DEV_INSTANCE_NAME = "jang2su-dev"
DEV_BUNDLE = "medium_3_0"  # 2GB RAM, 2 vCPU, 60GB SSD, 3TB transfer ($12/mo)

# Coolify SSH public key (jang2su-deploy, ed25519)
COOLIFY_SSH_PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII4ZEcmH/StNX0T5yo71HmuOG9xXUmMmzm4jRn3wwQ8H jang2su-deploy"

# PROD RDS security group — each per-project prod instance connects to PROD RDS
# (p{id}_db) over the PUBLIC endpoint using its own public egress IP, because the
# Lightsail VPC is NOT peered with the RDS VPC. So a new prod instance can't reach
# its DB until its IP is authorized on 3306. Dev/RC run on the shared jang2su-dev
# instance (static IP, added once), so only per-project prod instances need this to
# be automated. (2026-07-15: p83/slicemind DB outage — its IP had been left off.)
PROD_RDS_SECURITY_GROUP_ID = "sg-059298e75dc5b3b40"
PROD_RDS_PORT = 3306

# Coolify orchestrator host — its API port 8000 is firewall-restricted to a static
# allow-list (factory + VPN + every managed server). A per-project prod instance is
# a managed server that phones home to :8000 (Sentinel metrics / build callbacks), so
# its public IP must be added to that allow-list on deploy, same as PROD RDS 3306.
# The Lightsail instance firewall replaces per-port, so we read-modify-write the 8000
# rule's CIDR list. (Dev/RC ride the shared jang2su-dev instance, added once.)
COOLIFY_HOST_INSTANCE = "factory-coolify-host"
COOLIFY_API_PORT = 8000


class LightsailService:
    """AWS Lightsail instance management for prod deployments."""

    def __init__(self, region: str = REGION):
        profile = os.environ.get("AWS_PROFILE")
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        self.client = session.client("lightsail", region_name=region)
        self.ec2 = session.client("ec2", region_name=region)  # PROD RDS SG management
        self.region = region

    def _instance_name(self, project_id: int) -> str:
        return f"{INSTANCE_NAME_PREFIX}p{project_id}"

    async def get_instance(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Get instance info for a project. Returns None if not exists."""
        name = self._instance_name(project_id)
        try:
            result = await asyncio.to_thread(
                self.client.get_instance, instanceName=name
            )
            return result.get("instance")
        except self.client.exceptions.NotFoundException:
            return None
        except Exception as e:
            logger.error("Failed to get instance %s: %s", name, e)
            return None

    async def get_instance_ip(self, project_id: int) -> Optional[str]:
        """Get public IP of a project's instance."""
        instance = await self.get_instance(project_id)
        if instance:
            return instance.get("publicIpAddress")
        return None

    async def create_instance(self, project_id: int) -> Dict[str, Any]:
        """Create a new Lightsail instance for a project.

        Returns dict with 'ip', 'name', 'status'.
        """
        name = self._instance_name(project_id)
        logger.info("[Project#%d] Creating Lightsail instance: %s", project_id, name)

        # Check if already exists
        existing = await self.get_instance(project_id)
        if existing:
            ip = existing.get("publicIpAddress", "")
            logger.info("[Project#%d] Instance already exists: %s (%s)", project_id, name, ip)
            return {"name": name, "ip": ip, "status": "exists"}

        # Create instance
        try:
            await asyncio.to_thread(
                self.client.create_instances,
                instanceNames=[name],
                availabilityZone=AZ,
                blueprintId=BLUEPRINT,
                bundleId=BUNDLE,
                keyPairName=KEY_PAIR,
            )
        except Exception as e:
            logger.error("[Project#%d] Failed to create instance: %s", project_id, e)
            return {"name": name, "ip": "", "status": "failed", "error": str(e)}

        # Wait for running (max 5 minutes)
        ip = await self._wait_for_running(name, timeout=300)
        if not ip:
            return {"name": name, "ip": "", "status": "timeout"}

        logger.info("[Project#%d] Instance created: %s (%s)", project_id, name, ip)
        return {"name": name, "ip": ip, "status": "running"}

    async def _wait_for_running(self, name: str, timeout: int = 300) -> Optional[str]:
        """Wait for instance to be running. Returns IP or None."""
        start = time.time()
        while time.time() - start < timeout:
            try:
                result = await asyncio.to_thread(
                    self.client.get_instance, instanceName=name
                )
                instance = result.get("instance", {})
                state = instance.get("state", {}).get("name", "")
                if state == "running":
                    return instance.get("publicIpAddress")
            except Exception:
                pass
            await asyncio.sleep(5)
        return None

    async def setup_instance(self, project_id: int, ip: str) -> bool:
        """Setup Docker, Traefik, SSH keys on a new instance.

        Runs commands via Lightsail default key pair.
        Returns True if successful.
        """
        name = self._instance_name(project_id)
        logger.info("[Project#%d] Setting up instance %s (%s)", project_id, name, ip)

        # Wait for SSH to be ready
        await asyncio.sleep(30)

        # Get Lightsail default key for initial SSH
        try:
            key_result = await asyncio.to_thread(
                self.client.download_default_key_pair
            )
            private_key = key_result.get("privateKeyBase64", "")
        except Exception as e:
            logger.error("[Project#%d] Failed to download default key: %s", project_id, e)
            return False

        # Write temp key file
        import tempfile
        import os
        key_file = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False)
        key_file.write(private_key)
        key_file.close()
        os.chmod(key_file.name, 0o600)

        try:
            success = await self._run_setup_commands(ip, key_file.name, project_id)
            return success
        finally:
            os.unlink(key_file.name)

    async def _run_setup_commands(self, ip: str, key_path: str, project_id: int) -> bool:
        """Run setup commands on the instance via SSH."""
        import subprocess

        def ssh_exec(command: str) -> bool:
            result = subprocess.run(
                [
                    "ssh", "-o", "StrictHostKeyChecking=no",
                    "-o", "ConnectTimeout=15",
                    "-o", "ServerAliveInterval=5",
                    "-i", key_path,
                    f"ec2-user@{ip}",
                    command,
                ],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode != 0:
                logger.error("SSH command failed on %s: %s", ip, result.stderr[:500])
                return False
            return True

        # Step 1: Install base tools.
        #   NOTE: do NOT list `curl` — AL2023 ships `curl-minimal` (which already
        #   provides the curl command), and explicitly installing full `curl`
        #   conflicts with curl-minimal → dnf aborts the whole transaction.
        #   curl is preinstalled on both AL2 and AL2023, so omit it.
        logger.info("[Project#%d] Installing base tools...", project_id)
        if not await asyncio.to_thread(ssh_exec,
            "sudo yum update -y -q && "
            "sudo yum install -y -q wget git jq tar gzip ca-certificates yum-utils"
        ):
            return False

        # Step 2: Install Docker.
        #   AL2023: `docker` is in the default repos → `yum install docker` (yum→dnf) works.
        #   AL2 (legacy): needs `amazon-linux-extras enable docker` first — kept behind
        #   `|| true` so it's a harmless no-op on AL2023 (command not found).
        logger.info("[Project#%d] Installing Docker...", project_id)
        if not await asyncio.to_thread(ssh_exec,
            "sudo amazon-linux-extras enable docker || true && "
            "sudo yum clean metadata && "
            "sudo yum install -y -q docker && "
            "sudo systemctl enable docker && "
            "sudo systemctl start docker && "
            "sudo usermod -aG docker ec2-user"
        ):
            return False

        # Step 3: Install Docker Compose v2 plugin
        logger.info("[Project#%d] Installing Docker Compose v2...", project_id)
        if not await asyncio.to_thread(ssh_exec,
            "sudo mkdir -p /usr/local/lib/docker/cli-plugins && "
            'sudo curl -fL "https://github.com/docker/compose/releases/download/v2.40.0/docker-compose-linux-$(uname -m)" '
            "-o /usr/local/lib/docker/cli-plugins/docker-compose && "
            "sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-compose && "
            "sudo mkdir -p /usr/libexec/docker/cli-plugins && "
            "sudo ln -sf /usr/local/lib/docker/cli-plugins/docker-compose /usr/libexec/docker/cli-plugins/docker-compose"
        ):
            return False

        # Step 4: Create coolify Docker network
        logger.info("[Project#%d] Creating Docker network...", project_id)
        await asyncio.to_thread(ssh_exec,
            "sudo docker network create --attachable coolify 2>/dev/null || true"
        )

        # Step 5: Ensure `dnf` exists (Coolify validation requires it).
        #   AL2023 already ships real /usr/bin/dnf (and yum→dnf). Creating
        #   dnf→yum there would make a symlink LOOP (dnf→yum→dnf) and break
        #   the package manager, so only symlink when dnf is genuinely missing (AL2).
        await asyncio.to_thread(ssh_exec,
            "command -v dnf >/dev/null 2>&1 || sudo ln -sf /usr/bin/yum /usr/bin/dnf"
        )

        # Step 6: Configure 2GB swap
        logger.info("[Project#%d] Configuring swap...", project_id)
        await asyncio.to_thread(ssh_exec,
            "if [ ! -f /swapfile ]; then "
            "sudo fallocate -l 2G /swapfile && "
            "sudo chmod 600 /swapfile && "
            "sudo mkswap /swapfile && "
            "sudo swapon /swapfile && "
            "echo '/swapfile swap swap defaults 0 0' | sudo tee -a /etc/fstab > /dev/null; "
            "fi"
        )

        # Step 7: Setup SSH keys for root (Coolify needs root access)
        logger.info("[Project#%d] Setting up SSH keys...", project_id)
        if not await asyncio.to_thread(ssh_exec,
            "sudo mkdir -p /root/.ssh && "
            "sudo chmod 700 /root/.ssh && "
            "sudo sed -i '/command=\"echo.*Please login/d' /root/.ssh/authorized_keys && "
            f"echo '{COOLIFY_SSH_PUBKEY}' | sudo tee -a /root/.ssh/authorized_keys > /dev/null && "
            "sudo sort -u -o /root/.ssh/authorized_keys /root/.ssh/authorized_keys && "
            "sudo chmod 600 /root/.ssh/authorized_keys && "
            "sudo sed -i 's/^#*PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config && "
            "sudo systemctl reload sshd"
        ):
            return False

        # Step 6: Configure firewall
        logger.info("[Project#%d] Configuring firewall...", project_id)
        name = self._instance_name(project_id)
        # Allowed SSH sources (post-2026-05-15 audit):
        #   - VPN gateway (vpn-01)
        #   - factory-coolify-host (deploys via Coolify)
        #   - factory-jp-dev NAT egress (alpha factory)
        # Previously included my-developer-* infra (cross-project access)
        # which was unintentional drift — removed per security audit.
        coolify_cidrs = [
            "3.112.4.48/32",     # VPN
            "18.178.164.80/32",  # factory-coolify-host
            "35.72.190.36/32",   # alpha factory NAT egress
        ]
        try:
            await asyncio.to_thread(
                self.client.put_instance_public_ports,
                instanceName=name,
                portInfos=[
                    {"fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": coolify_cidrs},
                    {"fromPort": 80, "toPort": 80, "protocol": "tcp"},
                    {"fromPort": 443, "toPort": 443, "protocol": "tcp"},
                ],
            )
        except Exception as e:
            logger.warning("[Project#%d] Firewall config failed (non-fatal): %s", project_id, e)

        # Step 7: Deploy Traefik proxy
        logger.info("[Project#%d] Deploying Traefik proxy...", project_id)
        await asyncio.to_thread(ssh_exec,
            "sudo mkdir -p /data/coolify/proxy/dynamic && "
            "sudo touch /data/coolify/proxy/acme.json && "
            "sudo chmod 600 /data/coolify/proxy/acme.json"
        )

        traefik_yml = (
            "name: coolify-proxy\\n"
            "networks:\\n  coolify:\\n    external: true\\n"
            "services:\\n  traefik:\\n"
            "    container_name: coolify-proxy\\n"
            "    image: traefik:v3.6\\n"
            "    restart: unless-stopped\\n"
            "    networks:\\n      - coolify\\n"
            "    ports:\\n"
            "      - 80:80\\n      - 443:443\\n"
            "      - 443:443/udp\\n      - 8080:8080\\n"
            "    healthcheck:\\n"
            "      test: wget -qO- http://localhost:80/ping || exit 1\\n"
            "      interval: 4s\\n      timeout: 2s\\n      retries: 5\\n"
            "    volumes:\\n"
            "      - /var/run/docker.sock:/var/run/docker.sock:ro\\n"
            "      - /data/coolify/proxy/:/traefik\\n"
            "    command:\\n"
            "      - --ping=true\\n"
            "      - --ping.entrypoint=http\\n"
            "      - --api.dashboard=true\\n"
            "      - --entrypoints.http.address=:80\\n"
            "      - --entrypoints.https.address=:443\\n"
            "      - --entrypoints.https.http3\\n"
            "      - --providers.file.directory=/traefik/dynamic/\\n"
            "      - --providers.file.watch=true\\n"
            "      - --certificatesresolvers.letsencrypt.acme.httpchallenge=true\\n"
            "      - --certificatesresolvers.letsencrypt.acme.httpchallenge.entrypoint=http\\n"
            "      - --certificatesresolvers.letsencrypt.acme.storage=/traefik/acme.json\\n"
            "      - --providers.docker=true\\n"
            "      - --providers.docker.exposedbydefault=false\\n"
            "    labels:\\n"
            "      - traefik.enable=true\\n"
            "      - coolify.managed=true\\n"
            "      - coolify.proxy=true\\n"
        )
        await asyncio.to_thread(ssh_exec,
            f"echo -e '{traefik_yml}' | sudo tee /data/coolify/proxy/docker-compose.yml > /dev/null"
        )
        await asyncio.to_thread(ssh_exec,
            "cd /data/coolify/proxy && sudo docker compose pull -q && sudo docker compose up -d"
        )

        logger.info("[Project#%d] Instance setup complete: %s", project_id, ip)
        return True

    async def register_in_coolify(self, project_id: int, ip: str) -> Optional[str]:
        """Register the instance as a Coolify server. Returns existing or new server UUID.

        If an existing Coolify server is found with the same name but a stale IP
        (pointing to a previously-deleted Lightsail instance), it is force-deleted
        before a fresh registration. Reusing a stale server UUID causes deploys
        to SSH to the dead IP.
        """
        from app.services.coolify_service import coolify_service, COOLIFY_PRIVATE_KEY_UUID

        name = self._instance_name(project_id)

        # Check if already registered
        try:
            servers = await coolify_service.list_servers()
            for s in servers:
                if not isinstance(s, dict) or s.get("name") != name:
                    continue
                server_uuid = s.get("uuid", "")
                registered_ip = s.get("ip", "")
                if registered_ip == ip:
                    logger.info(
                        "[Project#%d] Already registered in Coolify: %s (uuid: %s, ip: %s)",
                        project_id, name, server_uuid, registered_ip,
                    )
                    return server_uuid
                # Stale registration — same name, different IP. Force delete and re-register.
                logger.warning(
                    "[Project#%d] Stale Coolify server %s: registered ip=%s, actual ip=%s. Force deleting...",
                    project_id, name, registered_ip or "(unknown)", ip,
                )
                try:
                    await coolify_service._request("DELETE", f"/servers/{server_uuid}?force=true")
                    logger.info("[Project#%d] Stale Coolify server deleted: %s", project_id, server_uuid)
                except Exception as e:
                    logger.error("[Project#%d] Failed to force-delete stale server %s: %s", project_id, server_uuid, e)
                break  # Exit loop — proceed to fresh registration below
        except Exception:
            pass

        logger.info("[Project#%d] Registering %s in Coolify...", project_id, name)
        try:
            result = await coolify_service._request("POST", "/servers", {
                "name": name,
                "description": f"dev-factory project {project_id}",
                "ip": ip,
                "port": 22,
                "user": "root",
                "private_key_uuid": COOLIFY_PRIVATE_KEY_UUID,
            })
            server_uuid = result.get("uuid", "")
            logger.info("[Project#%d] Registered in Coolify: %s (uuid: %s)", project_id, name, server_uuid)
            return server_uuid
        except Exception as e:
            logger.error("[Project#%d] Coolify registration failed: %s", project_id, e)
            return None

    async def list_hosted_zones(self) -> list:
        """List Route 53 hosted zones."""
        try:
            route53 = boto3.client("route53")
            result = await asyncio.to_thread(route53.list_hosted_zones)
            zones = []
            for zone in result.get("HostedZones", []):
                name = zone["Name"].rstrip(".")
                zones.append({"name": name, "id": zone["Id"].split("/")[-1]})
            return zones
        except Exception as e:
            logger.error("Failed to list hosted zones: %s", e)
            return []

    def _get_hosted_zone_id(self, domain: str) -> str:
        """Get hosted zone ID for a domain. Falls back to jan2s.ai."""
        zone_map = {
            "jan2s.ai": "Z009048020OKR00KJL0WL",
            "dolbomnote.com": "Z0777980182K5VZ0SD73C",
            "minnanocare.jp": "Z08267363TEKNH8LG6L1S",
            "sumatabe.jp": "Z0595029MSY7TXXMINY9",
        }
        return zone_map.get(domain, zone_map["jan2s.ai"])

    async def check_dns_record(self, subdomain: str, domain: str = "jan2s.ai") -> Optional[str]:
        """Check if a DNS A record exists. Returns the IP if found, None otherwise."""
        hosted_zone_id = self._get_hosted_zone_id(domain)
        fqdn = f"{subdomain}.{domain}"
        try:
            route53 = boto3.client("route53")
            result = await asyncio.to_thread(
                route53.list_resource_record_sets,
                HostedZoneId=hosted_zone_id,
                StartRecordName=fqdn,
                StartRecordType="A",
                MaxItems="1",
            )
            records = result.get("ResourceRecordSets", [])
            if records and records[0].get("Name", "").rstrip(".") == fqdn:
                return records[0]["ResourceRecords"][0]["Value"]
        except Exception as e:
            logger.error("Failed to check DNS record %s: %s", fqdn, e)
        return None

    async def create_dns_record(self, subdomain: str, ip: str, domain: str = "jan2s.ai") -> bool:
        """Create A record in Route 53 for the deployed app."""
        hosted_zone_id = self._get_hosted_zone_id(domain)
        fqdn = f"{subdomain}.{domain}"

        logger.info("Creating DNS record: %s → %s", fqdn, ip)
        try:
            route53 = boto3.client("route53")
            await asyncio.to_thread(
                route53.change_resource_record_sets,
                HostedZoneId=hosted_zone_id,
                ChangeBatch={
                    "Changes": [{
                        "Action": "UPSERT",
                        "ResourceRecordSet": {
                            "Name": fqdn,
                            "Type": "A",
                            "TTL": 300,
                            "ResourceRecords": [{"Value": ip}],
                        },
                    }],
                },
            )
            logger.info("DNS record created: %s → %s", fqdn, ip)
            return True
        except Exception as e:
            logger.error("Failed to create DNS record: %s", e)
            return False

    async def delete_dns_record(self, subdomain: str, domain: str = "jan2s.ai") -> bool:
        """Delete A record from Route 53."""
        hosted_zone_id = self._get_hosted_zone_id(domain)
        fqdn = f"{subdomain}.{domain}"

        try:
            route53 = boto3.client("route53")
            result = await asyncio.to_thread(
                route53.list_resource_record_sets,
                HostedZoneId=hosted_zone_id,
                StartRecordName=fqdn,
                StartRecordType="A",
                MaxItems="1",
            )
            records = result.get("ResourceRecordSets", [])
            if records and records[0].get("Name", "").rstrip(".") == fqdn:
                ip = records[0]["ResourceRecords"][0]["Value"]
                await asyncio.to_thread(
                    route53.change_resource_record_sets,
                    HostedZoneId=hosted_zone_id,
                    ChangeBatch={
                        "Changes": [{
                            "Action": "DELETE",
                            "ResourceRecordSet": {
                                "Name": fqdn,
                                "Type": "A",
                                "TTL": 300,
                                "ResourceRecords": [{"Value": ip}],
                            },
                        }],
                    },
                )
                logger.info("DNS record deleted: %s", fqdn)
            return True
        except Exception as e:
            logger.error("Failed to delete DNS record: %s", e)
            return False

    async def delete_instance(self, project_id: int) -> bool:
        """Delete a Lightsail instance."""
        name = self._instance_name(project_id)
        logger.info("[Project#%d] Deleting instance: %s", project_id, name)
        # Remove this instance's IP from both allow-lists (PROD RDS 3306 + coolify
        # host 8000) before deletion so a released (and possibly reassigned) public
        # IP isn't left whitelisted. Both are non-fatal.
        ip = await self.get_instance_ip(project_id)
        if ip:
            await self.revoke_rds_ingress(project_id, ip)
            await self.revoke_coolify_ingress(project_id, ip)
        try:
            await asyncio.to_thread(
                self.client.delete_instance, instanceName=name
            )
            return True
        except Exception as e:
            logger.error("[Project#%d] Failed to delete instance: %s", project_id, e)
            return False

    async def lock_down_ssh(self, project_id: int) -> None:
        """Restrict SSH to Coolify server IP only (disables browser SSH)."""
        name = self._instance_name(project_id)
        try:
            await asyncio.to_thread(
                self.client.put_instance_public_ports,
                instanceName=name,
                portInfos=[
                    {"fromPort": 22, "toPort": 22, "protocol": "tcp",
                     # Keep in sync with coolify_cidrs in setup_instance above.
                     "cidrs": [
                         "3.112.4.48/32",     # VPN
                         "18.178.164.80/32",  # factory-coolify-host
                         "35.72.190.36/32",   # alpha factory NAT egress
                     ]},
                    {"fromPort": 80, "toPort": 80, "protocol": "tcp"},
                    {"fromPort": 443, "toPort": 443, "protocol": "tcp"},
                ],
            )
            logger.info("[Project#%d] SSH locked down to Coolify IP only", project_id)
        except Exception as e:
            logger.warning("[Project#%d] SSH lockdown failed (non-fatal): %s", project_id, e)

    async def authorize_rds_ingress(self, project_id: int, ip: str) -> bool:
        """Authorize a prod instance's public IP on the PROD RDS security group (3306).

        A prod app reaches PROD RDS over the public endpoint using its instance's
        public egress IP, so a freshly-created prod instance can't connect until its
        IP is on the RDS SG. Idempotent (a duplicate rule is treated as success) and
        non-fatal — a failure is logged but never blocks the deploy (the IP can still
        be added by hand). See PROD_RDS_SECURITY_GROUP_ID.
        """
        cidr = f"{ip}/32"
        try:
            await asyncio.to_thread(
                self.ec2.authorize_security_group_ingress,
                GroupId=PROD_RDS_SECURITY_GROUP_ID,
                IpPermissions=[{
                    "IpProtocol": "tcp",
                    "FromPort": PROD_RDS_PORT,
                    "ToPort": PROD_RDS_PORT,
                    "IpRanges": [{
                        "CidrIp": cidr,
                        "Description": f"jang2su-app-p{project_id} prod (auto)",
                    }],
                }],
            )
            logger.info("[Project#%d] Authorized %s on PROD RDS SG :%d",
                        project_id, cidr, PROD_RDS_PORT)
            return True
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code")
            if code == "InvalidPermission.Duplicate":
                logger.info("[Project#%d] PROD RDS SG already allows %s (no-op)",
                            project_id, cidr)
                return True
            logger.warning("[Project#%d] PROD RDS SG authorize failed for %s "
                           "(non-fatal — app may not reach DB until added): %s",
                           project_id, cidr, e)
            return False

    async def revoke_rds_ingress(self, project_id: int, ip: str) -> bool:
        """Remove a prod instance's IP from the PROD RDS security group (cleanup).

        Called on instance deletion so a released/reassigned public IP isn't left
        whitelisted on PROD RDS. Idempotent (a missing rule is a no-op) and non-fatal.
        """
        cidr = f"{ip}/32"
        try:
            await asyncio.to_thread(
                self.ec2.revoke_security_group_ingress,
                GroupId=PROD_RDS_SECURITY_GROUP_ID,
                IpPermissions=[{
                    "IpProtocol": "tcp",
                    "FromPort": PROD_RDS_PORT,
                    "ToPort": PROD_RDS_PORT,
                    "IpRanges": [{"CidrIp": cidr}],
                }],
            )
            logger.info("[Project#%d] Revoked %s from PROD RDS SG :%d",
                        project_id, cidr, PROD_RDS_PORT)
            return True
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code")
            if code == "InvalidPermission.NotFound":
                return True
            logger.warning("[Project#%d] PROD RDS SG revoke failed for %s (non-fatal): %s",
                           project_id, cidr, e)
            return False

    async def _read_coolify_8000_cidrs(self) -> Optional[list]:
        """Current CIDR allow-list on the coolify host's :8000 rule, or None if absent."""
        states = await asyncio.to_thread(
            self.client.get_instance_port_states, instanceName=COOLIFY_HOST_INSTANCE
        )
        for p in states.get("portStates", []):
            if (p.get("fromPort") == COOLIFY_API_PORT
                    and p.get("toPort") == COOLIFY_API_PORT
                    and p.get("protocol") == "tcp"):
                return list(p.get("cidrs") or [])
        return None

    async def _write_coolify_8000_cidrs(self, cidrs: list) -> bool:
        """Replace the coolify host's :8000 CIDR list, preserving all other ports.

        Lightsail's put replaces the full port set, so we re-read every rule and put
        it back verbatim with only the 8000 CIDRs swapped. Returns False if no 8000
        rule exists (we never invent one).
        """
        states = await asyncio.to_thread(
            self.client.get_instance_port_states, instanceName=COOLIFY_HOST_INSTANCE
        )
        port_infos = []
        found = False
        for p in states.get("portStates", []):
            info = {"fromPort": p["fromPort"], "toPort": p["toPort"], "protocol": p["protocol"]}
            c = list(p.get("cidrs") or [])
            if (p.get("fromPort") == COOLIFY_API_PORT
                    and p.get("toPort") == COOLIFY_API_PORT
                    and p.get("protocol") == "tcp"):
                c = cidrs
                found = True
            if c:
                info["cidrs"] = c
            if p.get("ipv6Cidrs"):
                info["ipv6Cidrs"] = list(p["ipv6Cidrs"])
            if p.get("cidrListAliases"):
                info["cidrListAliases"] = list(p["cidrListAliases"])
            port_infos.append(info)
        if not found:
            return False
        await asyncio.to_thread(
            self.client.put_instance_public_ports,
            instanceName=COOLIFY_HOST_INSTANCE,
            portInfos=port_infos,
        )
        return True

    async def authorize_coolify_ingress(self, project_id: int, ip: str) -> bool:
        """Add a prod instance's public IP to the coolify host's :8000 allow-list.

        The instance is a Coolify-managed server that phones home to :8000; with 8000
        firewall-restricted it can't unless whitelisted. Idempotent (already-present is
        a no-op) and non-fatal — a failure is logged but never blocks the deploy.
        """
        cidr = f"{ip}/32"
        try:
            current = await self._read_coolify_8000_cidrs()
            if current is None:
                logger.warning("[Project#%d] coolify host :%d rule not found; "
                               "skipping IP add (non-fatal)", project_id, COOLIFY_API_PORT)
                return False
            if cidr in current:
                logger.info("[Project#%d] coolify host :%d already allows %s (no-op)",
                            project_id, COOLIFY_API_PORT, cidr)
                return True
            ok = await self._write_coolify_8000_cidrs(current + [cidr])
            if ok:
                logger.info("[Project#%d] Authorized %s on coolify host :%d",
                            project_id, cidr, COOLIFY_API_PORT)
            return ok
        except Exception as e:
            logger.warning("[Project#%d] coolify host :%d authorize failed for %s "
                           "(non-fatal): %s", project_id, COOLIFY_API_PORT, cidr, e)
            return False

    async def revoke_coolify_ingress(self, project_id: int, ip: str) -> bool:
        """Remove a prod instance's IP from the coolify host's :8000 allow-list (cleanup).

        Idempotent (missing IP is a no-op) and non-fatal.
        """
        cidr = f"{ip}/32"
        try:
            current = await self._read_coolify_8000_cidrs()
            if current is None or cidr not in current:
                return True
            ok = await self._write_coolify_8000_cidrs([c for c in current if c != cidr])
            if ok:
                logger.info("[Project#%d] Revoked %s from coolify host :%d",
                            project_id, cidr, COOLIFY_API_PORT)
            return ok
        except Exception as e:
            logger.warning("[Project#%d] coolify host :%d revoke failed for %s "
                           "(non-fatal): %s", project_id, COOLIFY_API_PORT, cidr, e)
            return False

    async def ensure_instance_for_project(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Full flow: create instance + setup + register in Coolify + lock down SSH.

        Returns dict with 'ip', 'server_uuid' or None on failure.
        """
        # Step 1: Create instance (SSH open to all for initial setup)
        result = await self.create_instance(project_id)
        ip = result.get("ip")
        if not ip:
            logger.error("[Project#%d] Instance creation failed", project_id)
            return None

        # Step 2: First deploy only (new instance) — setup + open the new instance's
        # public IP on the allow-lists it needs (PROD RDS 3306 + coolify host 8000).
        # A re-deploy (status == "exists") reuses the same IP and does nothing here;
        # the IP is removed again on app delete (delete_instance). Both authorize
        # calls are idempotent + non-fatal, so neither blocks the deploy.
        if result.get("status") != "exists":
            await self.authorize_rds_ingress(project_id, ip)
            await self.authorize_coolify_ingress(project_id, ip)

            success = await self.setup_instance(project_id, ip)
            if not success:
                logger.error("[Project#%d] Instance setup failed", project_id)
                return None

        # Step 3: Register in Coolify (needs SSH open)
        server_uuid = await self.register_in_coolify(project_id, ip)
        if not server_uuid:
            logger.error("[Project#%d] Coolify registration failed", project_id)
            return None

        # Step 4: Wait for Coolify to validate and install Docker + Traefik (trigger validate each poll)
        logger.info("[Project#%d] Waiting for Coolify server validation...", project_id)
        from app.services.coolify_service import coolify_service
        is_reachable = False
        is_usable = False
        for attempt in range(60):  # Max 10 minutes (60 * 10s)
            try:
                await coolify_service._request("GET", f"/servers/{server_uuid}/validate")
            except Exception:
                pass
            await asyncio.sleep(10)
            try:
                server_info = await coolify_service._request("GET", f"/servers/{server_uuid}")
                settings = server_info.get("settings", {})
                is_reachable = settings.get("is_reachable", False)
                is_usable = settings.get("is_usable", False)
                logger.info("[Project#%d] Coolify validation check %d: reachable=%s, usable=%s",
                            project_id, attempt + 1, is_reachable, is_usable)
                if is_reachable and is_usable:
                    break
            except Exception:
                pass

        if not (is_reachable and is_usable):
            logger.error("[Project#%d] Server validation failed after 10 minutes (reachable=%s, usable=%s)",
                         project_id, is_reachable, is_usable)
            return None

        return {"ip": ip, "server_uuid": server_uuid}

    async def ensure_dev_instance(self) -> Optional[Dict[str, Any]]:
        """Ensure shared dev Lightsail instance exists.

        Unlike per-project prod instances, dev uses a single shared instance
        for all projects. Server UUID and IP are cached in app_settings.json.

        Returns dict with 'ip', 'server_uuid' or None on failure.
        """
        from app.services.file_storage_service import FileStorageService

        storage = FileStorageService()

        # Check cache first
        cached_uuid = storage.get_setting("dev_server_uuid")
        cached_ip = storage.get_setting("dev_server_ip")
        if cached_uuid and cached_ip:
            # Verify instance still exists
            try:
                result = await asyncio.to_thread(
                    self.client.get_instance, instanceName=DEV_INSTANCE_NAME
                )
                instance = result.get("instance", {})
                state = instance.get("state", {}).get("name", "")
                if state == "running":
                    logger.info("[Dev] Using cached dev instance: %s (%s)", DEV_INSTANCE_NAME, cached_ip)
                    return {"ip": cached_ip, "server_uuid": cached_uuid}
            except Exception:
                # Instance gone, clear cache and recreate
                logger.info("[Dev] Cached dev instance not found, recreating...")

        # Create instance
        logger.info("[Dev] Creating shared dev instance: %s", DEV_INSTANCE_NAME)
        try:
            existing = None
            try:
                result = await asyncio.to_thread(
                    self.client.get_instance, instanceName=DEV_INSTANCE_NAME
                )
                existing = result.get("instance")
            except Exception:
                pass

            if existing:
                ip = existing.get("publicIpAddress", "")
                logger.info("[Dev] Instance already exists: %s (%s)", DEV_INSTANCE_NAME, ip)
            else:
                await asyncio.to_thread(
                    self.client.create_instances,
                    instanceNames=[DEV_INSTANCE_NAME],
                    availabilityZone=AZ,
                    blueprintId=BLUEPRINT,
                    bundleId=DEV_BUNDLE,
                    keyPairName=KEY_PAIR,
                )
                ip = await self._wait_for_running(DEV_INSTANCE_NAME, timeout=300)
                if not ip:
                    logger.error("[Dev] Instance creation timed out")
                    return None
                logger.info("[Dev] Instance created: %s (%s)", DEV_INSTANCE_NAME, ip)

                # Setup Docker + Traefik (reuse setup but with dev firewall)
                success = await self._setup_dev_instance(ip)
                if not success:
                    logger.error("[Dev] Instance setup failed")
                    return None

            # Register in Coolify
            from app.services.coolify_service import coolify_service, COOLIFY_PRIVATE_KEY_UUID

            server_uuid = None
            # Check if already registered
            servers = await coolify_service.list_servers()
            for s in servers:
                if isinstance(s, dict) and s.get("name") == DEV_INSTANCE_NAME:
                    server_uuid = s.get("uuid", "")
                    break

            if not server_uuid:
                logger.info("[Dev] Registering %s in Coolify...", DEV_INSTANCE_NAME)
                result = await coolify_service._request("POST", "/servers", {
                    "name": DEV_INSTANCE_NAME,
                    "description": "dev-factory shared dev server",
                    "ip": ip,
                    "port": 22,
                    "user": "root",
                    "private_key_uuid": COOLIFY_PRIVATE_KEY_UUID,
                })
                server_uuid = result.get("uuid", "")

                # Wait for Coolify validation
                logger.info("[Dev] Waiting for Coolify server validation...")
                for attempt in range(12):
                    await asyncio.sleep(10)
                    try:
                        server_info = await coolify_service._request("GET", f"/servers/{server_uuid}")
                        settings = server_info.get("settings", {})
                        if settings.get("is_reachable") and settings.get("is_usable"):
                            logger.info("[Dev] Coolify validation passed (attempt %d)", attempt + 1)
                            break
                    except Exception:
                        pass

            # Cache in app_settings
            storage.set_setting("dev_server_uuid", server_uuid)
            storage.set_setting("dev_server_ip", ip)
            logger.info("[Dev] Dev instance ready: %s (uuid: %s)", ip, server_uuid)

            return {"ip": ip, "server_uuid": server_uuid}

        except Exception as e:
            logger.error("[Dev] Failed to ensure dev instance: %s", e)
            return None

    async def _setup_dev_instance(self, ip: str) -> bool:
        """Setup Docker + Traefik on dev instance with dev-specific firewall.

        Reuses setup_instance logic but with DEV_INSTANCE_NAME for firewall.
        """
        logger.info("[Dev] Setting up instance %s (%s)", DEV_INSTANCE_NAME, ip)

        await asyncio.sleep(30)

        try:
            key_result = await asyncio.to_thread(self.client.download_default_key_pair)
            private_key = key_result.get("privateKeyBase64", "")
        except Exception as e:
            logger.error("[Dev] Failed to download default key: %s", e)
            return False

        import tempfile
        key_file = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False)
        key_file.write(private_key)
        key_file.close()
        os.chmod(key_file.name, 0o600)

        def ssh_exec(cmd: str) -> bool:
            import subprocess
            result = subprocess.run(
                ["ssh", "-i", key_file.name, "-o", "StrictHostKeyChecking=no",
                 f"ec2-user@{ip}", cmd],
                capture_output=True, text=True, timeout=300,
            )
            if result.returncode != 0:
                logger.warning("[Dev] SSH command failed: %s | stderr: %s", cmd[:80], result.stderr[:200])
            return result.returncode == 0

        try:
            # Docker
            logger.info("[Dev] Installing Docker...")
            await asyncio.to_thread(ssh_exec, "sudo yum install -y docker && sudo systemctl enable docker && sudo systemctl start docker && sudo usermod -aG docker ec2-user")

            # Docker Compose
            logger.info("[Dev] Installing Docker Compose...")
            await asyncio.to_thread(ssh_exec,
                'sudo curl -sL "https://github.com/docker/compose/releases/latest/download/docker-compose-$(uname -s)-$(uname -m)" -o /usr/local/bin/docker-compose && sudo chmod +x /usr/local/bin/docker-compose')

            # Coolify network
            logger.info("[Dev] Creating Docker network...")
            await asyncio.to_thread(ssh_exec, "sudo docker network create --attachable coolify 2>/dev/null || true")

            # SSH keys for root
            logger.info("[Dev] Setting up SSH keys...")
            await asyncio.to_thread(ssh_exec,
                f'sudo mkdir -p /root/.ssh && echo "{COOLIFY_SSH_PUBKEY}" | sudo tee -a /root/.ssh/authorized_keys && sudo chmod 600 /root/.ssh/authorized_keys && sudo sed -i "s/^#*PermitRootLogin.*/PermitRootLogin prohibit-password/" /etc/ssh/sshd_config && sudo systemctl restart sshd')

            # Traefik proxy (same config as prod)
            logger.info("[Dev] Deploying Traefik proxy...")
            traefik_setup = self._get_traefik_setup_commands()
            for cmd in traefik_setup:
                await asyncio.to_thread(ssh_exec, cmd)

            # Dev-specific firewall: standard ports + dev app range +
            # internal-tool range (9000-9299). Port 22 restricted to the same
            # 3 IPs as prod instances (VPN / Coolify / alpha NAT) — see
            # post-2026-05-15 audit. NEVER leave port 22 open to 0.0.0.0/0
            # on dev: Coolify caches "Server is not functional" state after a
            # single SSH failure window and breaks subsequent deploys.
            # Dev app ports (3001-3299) restricted to VPN + alpha NAT only
            # (post-2026-05-18): dev deployments are not public — engineers
            # reach them via VPN, Browser Test reaches them from alpha NAT.
            # 9000-9299: same restriction — used by minnano-jang2su factory
            # for its own dev app deploys on this shared instance.
            # minnano-jang2su deploys apps via Coolify but does not manage
            # this instance's firewall, so dev-factory is the sole owner
            # of the jang2su-dev port policy (no cross-repo drift to worry
            # about as of 2026-05-18).
            logger.info("[Dev] Configuring firewall (3-IP SSH whitelist + VPN-only 3001-3299, 9000-9299)...")
            await asyncio.to_thread(
                self.client.put_instance_public_ports,
                instanceName=DEV_INSTANCE_NAME,
                portInfos=[
                    {"fromPort": 22, "toPort": 22, "protocol": "tcp",
                     # Keep in sync with coolify_cidrs in setup_instance() above.
                     "cidrs": [
                         "3.112.4.48/32",     # VPN
                         "18.178.164.80/32",  # factory-coolify-host (deploys via SSH)
                         "35.72.190.36/32",   # alpha factory NAT egress
                     ]},
                    {"fromPort": 80, "toPort": 80, "protocol": "tcp"},
                    {"fromPort": 443, "toPort": 443, "protocol": "tcp"},
                    {"fromPort": 3001, "toPort": 3299, "protocol": "tcp",
                     "cidrs": [
                         "3.112.4.48/32",     # VPN (engineer browser access)
                         "35.72.190.36/32",   # alpha factory NAT (Browser Test)
                     ]},
                    {"fromPort": 9000, "toPort": 9299, "protocol": "tcp",
                     "cidrs": [
                         "3.112.4.48/32",     # VPN (engineer browser access)
                         "35.72.190.36/32",   # alpha factory NAT (minnano-jang2su factory)
                     ]},
                ],
            )

            logger.info("[Dev] Instance setup complete: %s", ip)
            return True
        except Exception as e:
            logger.error("[Dev] Setup failed: %s", e)
            return False
        finally:
            os.unlink(key_file.name)

    def _get_traefik_setup_commands(self) -> list:
        """Return shell commands to set up the Coolify Traefik proxy on the dev box.

        Dev HTTPS domains are VPN-only: ports 80/443 are firewall-restricted, so
        HTTP-01 can't be used — certs are issued via DNS-01 (Route53). Creds/zone
        come from file-based settings (data/app_settings.json, gitignored) and are
        written to /data/coolify/proxy/.aws.env (referenced via env_file).

        NO `version:` key — the box's docker compose (v5.x) rejects `version: 3.8`
        ("version must be a string"), which previously left the dev proxy
        permanently failing to start. LEGO_DISABLE_CNAME_SUPPORT stops lego from
        following the `*.jan2s.ai -> ELB` wildcard CNAME on _acme-challenge records.
        """
        from app.services.file_storage_service import FileStorageService
        st = FileStorageService()
        key_id = st.get_setting("dev_dns01_aws_key_id") or ""
        secret = st.get_setting("dev_dns01_aws_secret") or ""
        zone_id = st.get_setting("dev_dns01_zone_id") or "Z009048020OKR00KJL0WL"

        compose_content = """services:
  traefik:
    container_name: coolify-proxy
    image: traefik:v3.6
    restart: always
    ports:
      - "80:80"
      - "443:443/tcp"
      - "443:443/udp"
      - "8080:8080"
    env_file:
      - .aws.env
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - /data/coolify/proxy:/traefik
    command:
      - --api.dashboard=true
      - --api.insecure=true
      - --entrypoints.http.address=:80
      - --entrypoints.https.address=:443
      - --entrypoints.https.http2.maxConcurrentStreams=250
      - --entrypoints.https.http3
      - --providers.docker=true
      - --providers.docker.exposedByDefault=false
      - --providers.file.directory=/traefik/dynamic/
      - --providers.file.watch=true
      - --certificatesresolvers.letsencrypt.acme.dnschallenge=true
      - --certificatesresolvers.letsencrypt.acme.dnschallenge.provider=route53
      - --certificatesresolvers.letsencrypt.acme.email=admin@jan2s.ai
      - --certificatesresolvers.letsencrypt.acme.storage=/traefik/acme.json
    networks:
      - coolify
    labels:
      - coolify.managed=true
      - coolify.proxy=true
networks:
  coolify:
    external: true"""

        aws_env = (
            "AWS_REGION=ap-northeast-1\n"
            f"AWS_ACCESS_KEY_ID={key_id}\n"
            f"AWS_SECRET_ACCESS_KEY={secret}\n"
            f"AWS_HOSTED_ZONE_ID={zone_id}\n"
            "LEGO_DISABLE_CNAME_SUPPORT=true\n"
        )

        return [
            "sudo mkdir -p /data/coolify/proxy/dynamic",
            f"echo '{compose_content}' | sudo tee /data/coolify/proxy/docker-compose.yml > /dev/null",
            f"printf '%s' '{aws_env}' | sudo tee /data/coolify/proxy/.aws.env > /dev/null && sudo chmod 600 /data/coolify/proxy/.aws.env",
            "sudo touch /data/coolify/proxy/acme.json && sudo chmod 600 /data/coolify/proxy/acme.json",
            "cd /data/coolify/proxy && sudo docker compose pull -q && sudo docker compose up -d",
        ]


lightsail_service = LightsailService()

"""PROD RDS security-group automation for prod deploys.

Each per-project prod Lightsail instance reaches PROD RDS over the public endpoint
using its own public egress IP (the Lightsail VPC is not peered with the RDS VPC),
so a new prod instance can't connect to its DB until its IP is authorized on 3306.
These guard the auto-authorize (on deploy) / auto-revoke (on delete) wiring so a
regression can't silently reintroduce the manual step (2026-07-15 p83 DB outage).
"""
import asyncio
import inspect
from unittest.mock import MagicMock, patch

from app.services import lightsail_service
from app.services.lightsail_service import LightsailService


class _FakeClientError(Exception):
    """Mimics botocore ClientError: carries a .response['Error']['Code']."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _make_service() -> LightsailService:
    with patch.object(lightsail_service.boto3, "Session") as session_cls:
        session_cls.return_value = MagicMock()
        svc = LightsailService()
    svc.ec2 = MagicMock()
    svc.client = MagicMock()
    return svc


def test_prod_rds_sg_constants():
    assert lightsail_service.PROD_RDS_SECURITY_GROUP_ID == "sg-059298e75dc5b3b40"
    assert lightsail_service.PROD_RDS_PORT == 3306


def test_authorize_calls_ec2_with_ip_cidr():
    svc = _make_service()
    ok = asyncio.run(svc.authorize_rds_ingress(206, "52.69.142.198"))
    assert ok is True
    svc.ec2.authorize_security_group_ingress.assert_called_once()
    kwargs = svc.ec2.authorize_security_group_ingress.call_args.kwargs
    assert kwargs["GroupId"] == "sg-059298e75dc5b3b40"
    perm = kwargs["IpPermissions"][0]
    assert perm["FromPort"] == 3306 and perm["ToPort"] == 3306
    assert perm["IpRanges"][0]["CidrIp"] == "52.69.142.198/32"


def test_authorize_idempotent_on_duplicate():
    svc = _make_service()
    svc.ec2.authorize_security_group_ingress.side_effect = _FakeClientError(
        "InvalidPermission.Duplicate"
    )
    # Duplicate must be treated as success, never raised.
    assert asyncio.run(svc.authorize_rds_ingress(206, "1.2.3.4")) is True


def test_authorize_is_non_fatal_on_error():
    svc = _make_service()
    svc.ec2.authorize_security_group_ingress.side_effect = RuntimeError("boom")
    # A real failure returns False (logged) but does NOT raise into the deploy path.
    assert asyncio.run(svc.authorize_rds_ingress(206, "1.2.3.4")) is False


def test_revoke_calls_ec2_and_is_idempotent_on_notfound():
    svc = _make_service()
    assert asyncio.run(svc.revoke_rds_ingress(206, "52.69.142.198")) is True
    svc.ec2.revoke_security_group_ingress.assert_called_once()

    svc.ec2.revoke_security_group_ingress.side_effect = _FakeClientError(
        "InvalidPermission.NotFound"
    )
    assert asyncio.run(svc.revoke_rds_ingress(206, "52.69.142.198")) is True


def _coolify_states(cidrs):
    return {"portStates": [
        {"fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": ["3.112.4.48/32"]},
        {"fromPort": 80, "toPort": 80, "protocol": "tcp", "cidrs": ["0.0.0.0/0"],
         "ipv6Cidrs": ["::/0"]},
        {"fromPort": 8000, "toPort": 8000, "protocol": "tcp", "cidrs": list(cidrs)},
    ]}


def _put_8000_cidrs(mock_client):
    """CIDRs the code put onto the coolify :8000 rule."""
    kwargs = mock_client.put_instance_public_ports.call_args.kwargs
    for pi in kwargs["portInfos"]:
        if pi["fromPort"] == 8000:
            return pi.get("cidrs", [])
    return None


def test_coolify_authorize_adds_ip_and_preserves_others():
    svc = _make_service()
    svc.client.get_instance_port_states.return_value = _coolify_states(["35.72.190.36/32"])
    ok = asyncio.run(svc.authorize_coolify_ingress(206, "52.69.142.198"))
    assert ok is True
    put = _put_8000_cidrs(svc.client)
    assert "52.69.142.198/32" in put and "35.72.190.36/32" in put  # appended, not replaced
    # other ports must still be in the put set (not dropped)
    ports = [pi["fromPort"] for pi in
             svc.client.put_instance_public_ports.call_args.kwargs["portInfos"]]
    assert 22 in ports and 80 in ports and 8000 in ports


def test_coolify_authorize_idempotent_when_present():
    svc = _make_service()
    svc.client.get_instance_port_states.return_value = _coolify_states(["52.69.142.198/32"])
    assert asyncio.run(svc.authorize_coolify_ingress(206, "52.69.142.198")) is True
    svc.client.put_instance_public_ports.assert_not_called()  # already present → no write


def test_coolify_authorize_non_fatal_when_no_8000_rule():
    svc = _make_service()
    svc.client.get_instance_port_states.return_value = {"portStates": [
        {"fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": ["3.112.4.48/32"]}]}
    assert asyncio.run(svc.authorize_coolify_ingress(206, "1.2.3.4")) is False
    svc.client.put_instance_public_ports.assert_not_called()


def test_coolify_revoke_removes_ip():
    svc = _make_service()
    svc.client.get_instance_port_states.return_value = _coolify_states(
        ["52.69.142.198/32", "35.72.190.36/32"])
    assert asyncio.run(svc.revoke_coolify_ingress(206, "52.69.142.198")) is True
    put = _put_8000_cidrs(svc.client)
    assert "52.69.142.198/32" not in put and "35.72.190.36/32" in put


def test_coolify_revoke_noop_when_absent():
    svc = _make_service()
    svc.client.get_instance_port_states.return_value = _coolify_states(["35.72.190.36/32"])
    assert asyncio.run(svc.revoke_coolify_ingress(206, "52.69.142.198")) is True
    svc.client.put_instance_public_ports.assert_not_called()


def test_deploy_wires_authorize_first_deploy_only_and_delete_wires_revoke():
    src = inspect.getsource(lightsail_service)
    # both authorize calls exist and are gated behind the first-deploy check
    # (status != "exists"), so a re-deploy does nothing.
    gate = src.index('if result.get("status") != "exists":')
    a_rds = src.index("await self.authorize_rds_ingress(project_id, ip)")
    a_cool = src.index("await self.authorize_coolify_ingress(project_id, ip)")
    assert gate < a_rds and gate < a_cool
    # delete path revokes from both (fetches the IP first)
    assert "await self.revoke_rds_ingress(project_id, ip)" in src
    assert "await self.revoke_coolify_ingress(project_id, ip)" in src
